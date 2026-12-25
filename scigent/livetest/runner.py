"""Drive real SCIGENT over a live-test suite and capture per-turn output + latency (SOFT-1761).

Every mode runs IN-PROCESS through ``ScigentGateway.run_turn`` with no terminal (the terminal chat UI
that the old ``chat``/``ask`` modes drove under a pty or a subprocess was removed). The modes differ
only in session sharing, which :data:`~scigent.livetest.suite.MODE_SHARES_SESSION` owns:

* ``chat`` and ``gateway`` run every case as one turn on ONE session (multi-turn);
* ``ask`` runs every case on a FRESH session (one stateless turn per case).

A turn's deadline is a *scheduling* deadline rather than a kill — see :func:`_run_turn_bounded`.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from scigent.livetest.suite import MODE_SHARES_SESSION, SUITE_MODES, Suite

if TYPE_CHECKING:  # heavy import — the kernel is only needed for the annotation
    from scigent.kernel.agent import ResultDict
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

#: How long the harness waits for a cooperative ``interrupt`` to land before it says, in the log, that
#: it is now waiting indefinitely. Bounding only the *quiet* part of the wait is deliberate: the wait
#: itself cannot be bounded without abandoning a live turn (see :func:`_run_turn_bounded`), but a
#: harness that appears hung with no explanation is its own failure.
_INTERRUPT_GRACE_S = 30.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences (CSI + common variants).

    Public: this is the one cross-module import point (report.py imports it).
    """
    return _ANSI_RE.sub("", text)


@dataclass
class CaseResult:
    """The captured result of one case.

    Attributes
    ----------
    case_id, prompt
        Identify the case.
    raw_output
        The plain answer text of this case's turn (there is no terminal), or the failure capture when
        the turn raised — ``report.py`` writes it as the per-case ``<id>.out`` artifact and evaluates
        ``Expect.contains``/regex against it.
    latency_s
        Wall-clock seconds for the turn.
    timed_out
        True if the per-turn timeout fired before the turn completed.
    session_id
        The full 8-hex session id from the turn's authoritative result; ``None`` when the turn raised
        or the case never ran.
    result
        The authoritative ``ResultDict`` returned by ``ScigentGateway.run_turn``; ``None`` when the turn
        raised. ``report.py`` prefers this over scraping a summary panel (SOFT-2724).
    error
        One-line summary of a TECHNICAL failure (the turn raised), so a crash is distinguishable from
        an answer. Carrying it only inside ``raw_output`` would launder an exception into ordinary
        model output: the case would render like any other and the command would exit 0.
    """

    case_id: str
    prompt: str
    raw_output: str
    latency_s: float
    timed_out: bool = False
    session_id: str | None = None
    result: ResultDict | None = None
    error: str | None = None


def _default_gateway_factory(*, state_db: StateDB | None = None):  # noqa: ANN202 — returns a ScigentGateway
    """Build the real gateway. Lazy import: the kernel/gateway chain is heavy and only this mode needs it.

    Takes no persona: a persona pins a *session*, via ``GatewayContext.active_agent_id``, not a gateway.
    """
    from scigent.config import ScigentConfig
    from scigent.gateway.runner import ScigentGateway

    return ScigentGateway(config=ScigentConfig.from_env(), state_db=state_db)


@dataclass
class _TurnOutcome:
    """What a worker thread brings back — at most one of these is set.

    The exception has to cross the thread boundary as *data*: ``ScigentGateway.run_turn`` deliberately
    re-raises, and ``Thread.join`` does not propagate the target's exception. Left to itself an
    ordinary provider or DB failure would abort the suite before anything was written — the "failure
    is total rather than degraded" symptom this mode exists to remove.
    """

    result: ResultDict | None = None
    error: BaseException | None = None


def _failure_capture(exc: BaseException) -> str:
    """Render a failed turn into ``raw_output`` so the operator can see what actually broke.

    A blank capture would render as "the model answered nothing" — indistinguishable from a real empty
    answer, and scored the same way by ``Expect.contains``.
    """
    return "TURN FAILED — recorded instead of aborting the suite:\n" + "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )


def _lease_failure(case_id: str, prompt: str, exc: BaseException) -> CaseResult:
    return CaseResult(
        case_id=case_id,
        prompt=prompt,
        raw_output=_failure_capture(exc),
        latency_s=0.0,
        error=f"{type(exc).__name__}: {exc}",
    )


def _run_turn_bounded(
    gw,  # noqa: ANN001 — ScigentGateway-alike
    ctx,  # noqa: ANN001 — GatewayContext
    *,
    timeout_s: float,
    session_id: str,
) -> tuple[_TurnOutcome, bool]:
    """Run ONE turn on a worker thread under a **scheduling** deadline. Returns ``(outcome, overran)``.

    A host turn is unbounded by design (``kernel/agent.py``: "host is never bounded" — only delegates
    get a wall-clock ceiling), and Python cannot preempt a blocking call, so this deadline cannot be a
    kill: the turn runs in THIS process, so it cannot be abandoned the way a child process could.

    So on overrun the harness does the two things it honestly can — send the cooperative
    ``ScigentGateway.interrupt`` (which the kernel loop checks at its next boundary, and which therefore
    cannot stop an in-flight provider call), and stop scheduling further cases — and then **waits**.

    Waiting is the load-bearing part. ``_shutdown`` stops the job supervisor and unsubscribes the
    delivery rails; it joins only its *own* delivery workers, never ours. Returning while this thread
    is still inside ``run_turn`` would therefore tear that machinery down underneath a live turn that
    keeps spending. The worker owns the gateway until it is done.
    """
    outcome = _TurnOutcome()

    def _work() -> None:
        try:
            outcome.result = gw.run_turn(ctx)
        except BaseException as exc:  # noqa: BLE001 — carried out as data; re-raising would kill the report
            outcome.error = exc

    worker = threading.Thread(target=_work, name="livetest-gateway-turn", daemon=True)
    try:
        # ``start()`` is INSIDE the try: between it returning and the try being entered, the worker can
        # already be inside ``run_turn``, so an interrupt landing in that window would escape with the
        # turn live — the very race this block exists to close, merely narrower.
        worker.start()
        worker.join(timeout_s)
        overran = worker.is_alive()
        if overran:
            _interrupt_quietly(gw, session_id)
            worker.join(_INTERRUPT_GRACE_S)
            if worker.is_alive():
                logger.warning(
                    "session=%s: the turn did not stop within %.0fs of the interrupt. The livetest "
                    "deadline is a SCHEDULING deadline, not a kill — waiting for the turn to finish so "
                    "gateway teardown cannot race it. The turn may still be spending.",
                    session_id,
                    _INTERRUPT_GRACE_S,
                )
                _wait_out_the_turn(gw, session_id, worker)
    except BaseException:
        # Ctrl-C is the operator's documented remedy for a turn that ignores the interrupt, so it
        # lands on the ONE path where leaving early is unsafe: our caller's ``with`` would then run
        # ``_shutdown()`` — stopping the supervisor and unsubscribing the delivery rails — underneath
        # a turn that is still live and still spending. Ask the turn to stop, finish waiting, and only
        # then let the exception out. (A SECOND Ctrl-C interrupts this wait too and does escape: at
        # that point the operator has said "kill it" twice, and the daemon thread dies with the
        # process rather than holding the CLI open forever.)
        #
        # Waits through the SAME re-arming helper as the overrun tail. Interrupting once here and then
        # joining unbounded reproduced the stolen-interrupt hang inside the very handler that closes
        # the teardown race — the two paths have to share one policy or they drift apart again.
        if worker.ident is not None:  # started; ``join`` on a never-started thread raises RuntimeError
            _wait_out_the_turn(gw, session_id, worker)
        raise
    return outcome, overran


def _interrupt_quietly(gw, session_id: str) -> None:  # noqa: ANN001 — ScigentGateway-alike
    """Best-effort cooperative interrupt. A failure here must not cost the operator the report."""
    try:
        gw.interrupt(session_id)
    except Exception:  # noqa: BLE001
        logger.warning("interrupt(%s) raised; waiting for the turn regardless", session_id, exc_info=True)


def _wait_out_the_turn(gw, session_id: str, worker: threading.Thread) -> None:  # noqa: ANN001
    """Wait for ``worker``, re-arming the interrupt every grace window until it is gone.

    Keep asking, rather than waiting on one request that may never have reached us. ``interrupt``
    targets the SESSION, and a turn clears its interrupt flag when it starts — so a delivery wake (a
    finished background delegate) holding the per-session lock can absorb
    ours, after which our case begins with the flag cleared and runs unbounded while we wait. That is
    a hang rather than a crash, which is the worse failure to diagnose. Re-arming makes a stolen
    interrupt cost one window instead of the whole run. Turn-scoped cancellation is the real repair
    and is tracked separately (SOFT-2736).

    ONE helper for both the overrun tail and the Ctrl-C handler, deliberately: with the re-arm loop
    written out in only the first of those, a stolen first interrupt still hung the handler — which is
    the same defect this loop exists to remove, on the path the docs recommend. Sharing the policy is
    what stops the two from drifting apart again.
    """
    while worker.is_alive():
        _interrupt_quietly(gw, session_id)
        worker.join(_INTERRUPT_GRACE_S)


def _run_gateway(
    suite: Suite,
    *,
    workdir: Path | None,
    persona: str | None,
    state_db: StateDB | None,
    lease_guard: Callable[[], None],
    gateway_factory=None,  # noqa: ANN001 — () -> ScigentGateway-alike (test seam)
) -> list[CaseResult]:
    """Drive ``ScigentGateway.run_turn`` IN-PROCESS over the suite (SOFT-2724).

    ``run_turn`` is the documented WORLD→MIND boundary, so everything below it stays real — the model,
    the kernel loop, the dispatcher, the tool gate, Postgres and the audit trail. Nothing above it is
    involved: there is no terminal UI.

    Session sharing comes from :data:`~scigent.livetest.suite.MODE_SHARES_SESSION`, the one place that
    classifies a mode — ``report.py`` scopes per-case telemetry by the SAME table, so the driver and
    the report cannot disagree about whether cases share a session. A shared-session suite stops at the
    first timed-out or failed case (a wedged or broken session does not get the rest of the suite); a
    fresh-session-per-case suite runs every case, since no case can inherit another's state and the
    bounded-turn wait guarantees the previous turn is gone before the next starts.

    Parameters
    ----------
    suite
        The suite to run; every case becomes one turn.
    workdir
        The in-process gateway inherits this process's working directory, so anything else is refused.
    persona
        Effective persona, already resolved by :func:`run_suite`. Pinned on each NEW session only.
    gateway_factory
        Test seam. Returns a context manager yielding an object with ``new_session``/``run_turn``.
        Defaults to a real :class:`~scigent.gateway.runner.ScigentGateway`.

    Returns
    -------
    list[CaseResult]
        One result per case run, each carrying the authoritative ``ResultDict`` when the turn returned.
    """
    from scigent.gateway.runner import GatewayContext

    # In-process means the gateway inherits THIS process's cwd; there is no child to launch elsewhere.
    # Silently ignoring a different `workdir` would run the suite somewhere the caller did not ask for,
    # with no error. Refuse instead. (`chdir`-ing for the run is not an option: it is process-global,
    # and the bounded-turn wait means a turn can still be live when the run ends, so restoring it would
    # move ground under a running turn.)
    if workdir is not None and Path(workdir).resolve() != Path.cwd().resolve():
        raise ValueError(
            f"livetest runs in THIS process and cannot honour workdir={workdir!r} "
            f"(cwd is {Path.cwd()}). Chdir before calling."
        )

    shared_session = MODE_SHARES_SESSION[suite.mode]
    factory = gateway_factory or (lambda: _default_gateway_factory(state_db=state_db))
    results: list[CaseResult] = []
    with factory() as gw:
        sid = gw.new_session(ctx=GatewayContext(active_agent_id=persona)) if shared_session else None
        for case in suite.cases:
            try:
                lease_guard()
            except Exception as exc:  # noqa: BLE001 - a lost lease is a technical case failure
                results.append(_lease_failure(case.id, case.prompt, exc))
                break
            case_sid = sid or gw.new_session(ctx=GatewayContext(active_agent_id=persona))
            t0 = time.monotonic()
            outcome, timed_out = _run_turn_bounded(
                gw,
                GatewayContext(session_id=case_sid, text=case.prompt),
                timeout_s=suite.per_turn_timeout_s,
                session_id=case_sid,
            )
            out = outcome.result
            exc = outcome.error
            if exc is not None:
                raw = _failure_capture(exc)
                error = f"{type(exc).__name__}: {exc}"
            else:
                raw = (out.text if out is not None else "") or ""
                error = None
            results.append(
                CaseResult(
                    case_id=case.id,
                    prompt=case.prompt,
                    raw_output=raw,
                    latency_s=time.monotonic() - t0,
                    timed_out=timed_out,
                    error=error,
                    # A turn that completed AFTER the deadline still returns its authoritative result —
                    # keep it. Discarding it would leave the case unattributable in the report while its
                    # tool and cost rows sit in Postgres under a turn range nothing points at.
                    session_id=out.session_id if out is not None else None,
                    result=out,
                )
            )
            if shared_session and (timed_out or exc is not None):
                break  # a wedged or broken shared session does not get the rest of the suite
    return results


def run_suite(
    suite: Suite,
    *,
    workdir: Path | None = None,
    persona: str | None = None,
    state_db: StateDB | None = None,
    lease_guard: Callable[[], None] | None = None,
    gateway_factory=None,  # noqa: ANN001 — () -> ScigentGateway-alike (test seam)
) -> list[CaseResult]:
    """Run every case in ``suite`` against real SCIGENT, in-process, and capture the results.

    Parameters
    ----------
    suite
        The suite to run (``mode`` selects whether cases share one session).
    workdir
        Must be this process's working directory (or ``None``); see :func:`_run_gateway`.
    persona
        Optional explicit persona override (SOFT-1919 / LT2-4). When ``None`` it falls back to
        ``suite.persona``, so a direct ``run_suite(load_suite(...))`` caller honors the suite's own
        persona without repeating it.
    state_db
        Context-owned database injected into the in-process gateway.
    lease_guard
        Controller-health assertion called immediately before every case. A failure is recorded as
        a technical case result and stops further scheduling.
    gateway_factory
        Test seam; see :func:`_run_gateway`.

    Returns
    -------
    list[CaseResult]
        One result per case actually run.
    """
    if suite.mode not in MODE_SHARES_SESSION:
        # Fail loud rather than guess. A new mode added to Suite.mode's Literal without a sharing
        # classification would otherwise run with a guessed session policy (SOFT-2724).
        raise ValueError(f"run_suite: no driver for mode {suite.mode!r} (known: {SUITE_MODES})")
    return _run_gateway(
        suite,
        workdir=workdir,
        persona=persona if persona is not None else suite.persona,
        state_db=state_db,
        lease_guard=lease_guard or (lambda: None),
        gateway_factory=gateway_factory,
    )

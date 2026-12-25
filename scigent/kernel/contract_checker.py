"""Async, batched met/unmet checks for a closed ledger unit (Ledger v2, plan section 6).

When the graph switches over to a new contract, the kernel calls :func:`schedule_unit_check` for the
unit it just closed; when a ``result`` / ``sub_result`` attaches to the OPEN unit it calls it with the
open contract's id (live progress, n/m on the Subagents graph). The call only enqueues; one daemon
worker thread per process does the rest:

1. **Deterministic pass** (:func:`deterministic_verdicts`). Every evidence pointer of the unit's
   results is checked for existence (:func:`pointer_exists`: a path, a code-dev region id or a pytest
   id, with bounded file reads). Pointers are model output, so they are resolved ONLY under the
   session's evidence roots: a network (UNC) path, an absolute path outside the roots or a ``..``
   escape is never touched on disk and counts as unverifiable, not missing. A criterion that
   mentions (as a whole token) a missing pointer gets ``unmet`` with pass ``det``. It never writes
   ``met``: existence proves presence, not correctness.
2. **Usage governor.** ``OK`` calls; ``SOFT`` defers (the unit stays queued, retried on a governor
   event or after :data:`RETRY_S`); ``HARD`` writes ``unknown`` with pass ``skip``.
3. **LLM pass.** Units of the same session queued within :data:`BATCH_WINDOW_S` share ONE one-shot
   ``router.send(role="contract", structured=verdict_schema())`` call (``contract_model``,
   floor-exempt). The router enforces the schema when the serving provider's capabilities offer
   structured output and otherwise asks for it in the system prompt (``ModelRouter.structured_mode``).
   An enforced reply that yields no usable verdict object is re-asked once at once on the
   schema-in-prompt path. Verdicts are validated by hand on every path and appended with pass ``llm``. A criterion the reply leaves out is settled at once with pass ``skip``
   (``unknown``, or ``unmet`` when the deterministic pass found it unmet), so it is never re-sent.
   A failure is retried once after :data:`RETRY_S`; then ``unknown``/``skip``.

Verdicts are append-only nodes (``StateDB.add_ledger_verdicts``, idempotent per criterion and pass);
the newest by ``seq`` wins. A closed unit's criterion is settled by an ``llm`` / ``skip`` verdict. An
open unit's criterion is settled only by a newest verdict of ``met``: every other one is re-judged on
the next attached result, its verdicts keyed by the round (``r<results>``) so they append. Nothing here
blocks a turn or raises into the caller.

Model-facing text has one home each: the system prompt is ``scigent/prompts/contract_check.md`` and
the response schema (with its descriptions) is ``scigent/prompts/contract_verdict.schema.json``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from scigent.prompts import load_prompt
from scigent.runtime import usage_governor
from scigent.state.session_ledger import LEDGER_VERDICTS, LedgerUnitCheckInput, LedgerVerdictCreate

logger = logging.getLogger(__name__)

PROMPT_NAME: Final = "contract_check.md"
SCHEMA_NAME: Final = "contract_verdict.schema.json"
#: Units of one session queued within this window share one call.
BATCH_WINDOW_S: Final = 2.0
#: SOFT deferral timer and the single failure retry delay.
RETRY_S: Final = 60.0
#: Files above this size count as existing, with no segment check.
MAX_READ_BYTES: Final = 2 * 1024 * 1024
#: Result text is clipped to this many characters in the payload.
MSG_CLIP: Final = 1500
CONTRACT_DETAIL_CLIP: Final = 1500

REASON_MISSING: Final = "Evidence pointer not found: {ptr}"
REASON_HARD: Final = "Not checked: subscription usage is above the hard limit."
REASON_FAILED: Final = "Contract check failed."
REASON_OMITTED: Final = "Not checked: the verdict reply did not cover this criterion."

#: Passes that settle a criterion (a ``det`` unmet alone still leaves it pending for the LLM).
_FINAL_PASSES: Final = frozenset({"llm", "skip"})

#: Counters for logs and tests (best-effort, not locked across processes).
STATS: dict[str, int] = {"calls": 0, "failures": 0, "deferred": 0, "skipped": 0, "verdicts": 0}


# -- model-facing assets ---------------------------------------------------------------------------


def system_prompt() -> str:
    """The verdict call's system prompt (single home: ``contract_check.md``)."""
    return load_prompt(PROMPT_NAME)


def verdict_schema() -> dict[str, Any]:
    """The verdict call's response schema (single home: ``contract_verdict.schema.json``)."""
    return json.loads(load_prompt(SCHEMA_NAME))


# -- pointers --------------------------------------------------------------------------------------

_SEP = "::"
_RESERVED_SEGMENTS = frozenset({"@global", "@shell"})
_SUFFIX_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9_]{0,9}$")
_LINE_SUFFIX_RE = re.compile(r"^(?P<path>.+?):\d+(?::\d+)?$")
_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_QUOTES = "`'\"<>()[],;"


def _clean_pointer(ptr: str) -> str:
    s = str(ptr or "").strip()
    while s and s[0] in _QUOTES and s[-1] in _QUOTES and len(s) > 1:
        s = s[1:-1].strip()
    return s


class _Unverifiable(Exception):
    """The pointer names a place outside the evidence roots (or a network path): never probed."""


def _is_network_path(path_text: str) -> bool:
    """UNC / device / network forms (``\\\\host\\share``, ``//host/share``, ``\\\\?\\...``): probing one
    on Windows opens an SMB connection (and can leak the user's NTLM hash)."""
    head = path_text[:2]
    return head in ("\\\\", "//", "\\/", "/\\")


def _within(root: Path, path_text: str) -> Path | None:
    """``root/path_text`` normalised LEXICALLY (no filesystem access), or ``None`` when it is not
    inside ``root`` (an absolute path elsewhere, another drive, a ``..`` escape)."""
    try:
        base = os.path.normpath(os.path.abspath(os.fspath(root)))
        cand = os.path.normpath(os.path.join(base, path_text))
        if _is_network_path(cand) and not _is_network_path(base):
            return None
        if os.path.normcase(os.path.commonpath([base, cand])) != os.path.normcase(base):
            return None
    except (OSError, ValueError):
        return None
    return Path(cand)


def _resolve(path_text: str, roots: Sequence[Path]) -> Path | None:
    """The first existing file/dir for ``path_text`` under an evidence root; ``None`` if none exists.

    Only candidates lexically inside a root are probed. Raises :class:`_Unverifiable` when no root
    contains the pointer at all (a network path, an absolute path outside the roots, a ``..``
    escape): that pointer is never touched on disk."""
    if not path_text:
        return None
    if _is_network_path(path_text):
        raise _Unverifiable(path_text)
    candidates = [c for c in (_within(Path(root), path_text) for root in roots) if c is not None]
    if not candidates:
        raise _Unverifiable(path_text)
    for cand in candidates:
        try:
            if cand.exists():
                return cand
        except (OSError, ValueError):
            continue
    return None


def _looks_like_path(token: str) -> bool:
    if not token or any(ch.isspace() for ch in token) or _URL_RE.match(token):
        return False
    return "/" in token or "\\" in token or bool(_SUFFIX_RE.search(token))


def _strip_line_suffix(token: str) -> str:
    m = _LINE_SUFFIX_RE.match(token)
    return m.group("path") if m else token


def _segment_names(segments: Iterable[str]) -> list[str]:
    names: list[str] = []
    for raw in segments:
        seg = raw.strip()
        if "[" in seg:  # pytest parametrisation: test_x[a-b]
            seg = seg.split("[", 1)[0]
        seg = seg.split("#", 1)[0]  # region ordinal: prop#2
        if not seg or seg in _RESERVED_SEGMENTS:
            continue
        names.append(seg)
    return names


def _read_bounded(path: Path) -> str | None:
    """The file's text, or ``None`` when it is too large or unreadable (counts as existing)."""
    try:
        if not path.is_file() or path.stat().st_size > MAX_READ_BYTES:
            return None
        with path.open("rb") as fh:
            data = fh.read(MAX_READ_BYTES + 1)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def pointer_exists(ptr: str, roots: Sequence[Path]) -> bool | None:
    """Whether an evidence pointer exists; ``None`` when ``ptr`` is not a recognizable pointer.

    * ``path::seg::seg`` (a code-dev region id or a pytest id): the path must exist, and every name
      segment must appear as a whole word in the file text (``#k`` ordinals, ``@global``/``@shell``
      and pytest ``[params]`` stripped). Files above :data:`MAX_READ_BYTES` skip the segment check.
    * a path-like token (contains a slash or has a file suffix; a trailing ``:line`` is ignored):
      it must exist under a root (an absolute pointer must lie inside one).
    * anything else, or a pointer outside every root (never probed): ``None``.
    """
    token = _clean_pointer(ptr)
    if not token:
        return None
    try:
        if _SEP in token:
            path_text, *segments = token.split(_SEP)
            path_text = path_text.strip()
            if not path_text or not _looks_like_path(path_text):
                return None
            target = _resolve(path_text, roots)
            if target is None:
                return False
            names = _segment_names(segments)
            if not names:
                return True
            if target.is_dir():
                return False
            text = _read_bounded(target)
            if text is None:
                return True
            return all(re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text) for n in names)
        if not _looks_like_path(token):
            return None
        return _resolve(_strip_line_suffix(token), roots) is not None or _resolve(token, roots) is not None
    except _Unverifiable:
        return None
    except Exception:  # noqa: BLE001 - a check must never raise
        logger.debug("contract checker: pointer check failed for %r", ptr, exc_info=True)
        return None


def _pointer_mentions(ptr: str, roots: Sequence[Path]) -> tuple[str, ...]:
    """Strings whose presence in a criterion's text means it mentions ``ptr``: the full pointer, or the
    pointer from its path basename on (``mod.py`` for a path; ``mod.py::C::m`` for a region or test id
    whose file exists, so a criterion naming only the file is not blamed for a missing symbol in it)."""
    token = _clean_pointer(ptr)
    path_text, sep, rest = token.partition(_SEP)
    path_text = path_text.strip() if sep else _strip_line_suffix(token)
    base = re.split(r"[\\/]", path_text)[-1] if path_text else ""
    out = [token]
    if base:
        out.append(f"{base}{sep}{rest}")
        try:
            file_missing = bool(sep) and _resolve(path_text, roots) is None
        except _Unverifiable:
            file_missing = False
        if file_missing:
            out.append(base)  # the whole file is missing
    return tuple(s for s in out if s)


def _mentions(text: str, mention: str) -> bool:
    """Whether ``mention`` occurs in ``text`` as a whole token: not glued to a preceding word char,
    ``-`` or ``.`` (``data.py`` is not in ``metadata.py``) nor to a following word char, ``-`` or
    ``.<word>`` (``data.py`` is not in ``data.pyc``). A preceding slash is fine (``tests/data.py``)."""
    return re.search(rf"(?<![\w.-]){re.escape(mention)}(?![\w-]|\.\w)", text) is not None


# -- reading the check input (B1's ``LedgerUnitCheckInput``) ----------------------------------------


@dataclass(frozen=True)
class _Criterion:
    id: str
    text: str
    passes: frozenset[str]
    verdict: str = "pending"


@dataclass(frozen=True)
class _Result:
    kind: str
    msg: str
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class _Unit:
    unit_id: str
    title: str
    detail: str
    criteria: tuple[_Criterion, ...]
    results: tuple[_Result, ...]
    #: The open unit's check round (``r<results>``); '' for a closed unit.
    round: str = ""
    contract_id: str = ""

    def settled(self, c: _Criterion) -> bool:
        return c.verdict == "met" if self.round else bool(c.passes & _FINAL_PASSES)

    def unsettled(self) -> tuple[_Criterion, ...]:
        return tuple(c for c in self.criteria if not self.settled(c))


def _as_unit(check: LedgerUnitCheckInput, unit_id: str = "") -> _Unit:
    """The checker's unit. Checked by its contract id (not a ``unit`` id) means the OPEN unit."""
    results = tuple(
        _Result(kind=str(r.kind), msg=str(r.msg or ""), evidence=tuple(e for e in r.evidence if str(e).strip()))
        for r in check.results
    )
    is_open = bool(check.contract_id) and str(check.unit_id) == str(check.contract_id)
    return _Unit(
        unit_id=str(check.unit_id or unit_id),
        title=str(check.contract_title or ""),
        detail=str(check.contract_detail or ""),
        criteria=tuple(
            _Criterion(
                id=str(c.criterion_id),
                text=str(c.text or ""),
                passes=frozenset(c.passes or ()),
                verdict=str(c.verdict or "pending"),
            )
            for c in check.criteria
            if c.criterion_id
        ),
        results=results,
        round=f"r{len(results)}" if is_open else "",
        contract_id=str(check.contract_id or ""),
    )


def _verdict(criterion_id: str, verdict: str, pass_: str, reason: str, round_: str = "") -> LedgerVerdictCreate:
    return LedgerVerdictCreate.model_validate(
        {"criterion_id": criterion_id, "verdict": verdict, "pass": pass_, "reason": reason, "round": round_}
    )


# -- deterministic pass ----------------------------------------------------------------------------


def _existence(unit: _Unit, roots: Sequence[Path]) -> dict[str, bool | None]:
    seen: dict[str, bool | None] = {}
    for r in unit.results:
        for ptr in r.evidence:
            if ptr not in seen:
                seen[ptr] = pointer_exists(ptr, roots)
    return seen


def _det_reasons(unit: _Unit, existence: Mapping[str, bool | None], roots: Sequence[Path]) -> dict[str, str]:
    """criterion id -> det unmet reason, for criteria that mention a missing pointer (not settled ones)."""
    missing = [p for p, ok in existence.items() if ok is False]
    out: dict[str, str] = {}
    for c in unit.criteria:
        if unit.settled(c):
            continue
        for ptr in missing:
            if any(_mentions(c.text, m) for m in _pointer_mentions(ptr, roots)):
                out[c.id] = REASON_MISSING.format(ptr=ptr)
                break
    return out


def deterministic_verdicts(check: LedgerUnitCheckInput, roots: Sequence[Path]) -> list[LedgerVerdictCreate]:
    """``unmet`` (pass ``det``) for each criterion that mentions a missing evidence pointer. Never ``met``."""
    unit = _as_unit(check)
    reasons = _det_reasons(unit, _existence(unit, roots), roots)
    return [_verdict(cid, "unmet", "det", reason, unit.round) for cid, reason in reasons.items()]


# -- LLM payload and parse -------------------------------------------------------------------------


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: max(0, n - 1)] + "\u2026"


def _payload(
    units: Sequence[tuple[_Unit, tuple[_Criterion, ...], Mapping[str, bool | None], Mapping[str, str]]],
) -> dict[str, Any]:
    out = []
    for i, (unit, criteria, existence, det) in enumerate(units):
        crit = []
        for j, c in enumerate(criteria):
            item: dict[str, Any] = {"criterion": j, "text": c.text}
            if c.id in det:
                item["det"] = f"unmet: {det[c.id]}"
            crit.append(item)
        out.append(
            {
                "unit": i,
                "contract": {"title": unit.title, "detail": _clip(unit.detail, CONTRACT_DETAIL_CLIP)},
                "criteria": crit,
                "results": [
                    {
                        "kind": r.kind,
                        "msg": _clip(r.msg, MSG_CLIP),
                        "evidence": [{"ptr": p, "exists": existence.get(p)} for p in r.evidence],
                    }
                    for r in unit.results
                ],
            }
        )
    return {"units": out}


def _extract_json(text: str) -> Any:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except ValueError:
        start, end = s.find("{"), s.rfind("}")
        if start < 0 or end <= start:
            raise
        return json.loads(s[start : end + 1])


def parse_verdicts(text: str, shape: Sequence[int]) -> dict[tuple[int, int], tuple[str, str]]:
    """``(unit, criterion) -> (verdict, reason)`` from the model reply. Raises ``ValueError`` on bad JSON.

    ``shape[i]`` is the number of criteria sent for unit ``i``. Unknown indices are ignored; a bad
    verdict word becomes ``unknown``; the first entry for an index wins."""
    return parse_verdict_object(_extract_json(text), shape)


def parse_reply(resp: Any, shape: Sequence[int]) -> dict[tuple[int, int], tuple[str, str]]:
    """:func:`parse_verdict_object` of the provider-validated object (``resp.structured_output``) when
    there is one, else :func:`parse_verdicts` of ``resp.text``. Raises ``ValueError`` when neither holds
    a verdict object."""
    obj = getattr(resp, "structured_output", None)
    if isinstance(obj, Mapping):
        return parse_verdict_object(obj, shape)
    return parse_verdicts(str(getattr(resp, "text", "") or ""), shape)


def parse_verdict_object(obj: Any, shape: Sequence[int]) -> dict[tuple[int, int], tuple[str, str]]:
    """The validation half of :func:`parse_verdicts`, for an already-decoded reply object."""
    if not isinstance(obj, Mapping) or not isinstance(obj.get("verdicts"), list):
        raise ValueError("reply has no 'verdicts' array")
    out: dict[tuple[int, int], tuple[str, str]] = {}
    for v in obj["verdicts"]:
        if not isinstance(v, Mapping):
            continue
        u, c = v.get("unit"), v.get("criterion")
        if isinstance(u, bool) or isinstance(c, bool) or not isinstance(u, int) or not isinstance(c, int):
            continue
        if not (0 <= u < len(shape) and 0 <= c < shape[u]) or (u, c) in out:
            continue
        word = v.get("verdict")
        word = word.strip().lower() if isinstance(word, str) else ""
        reason = v.get("reason")
        out[(u, c)] = (word if word in LEDGER_VERDICTS else "unknown", _clip(str(reason or "").strip(), 500))
    return out


# -- the worker ------------------------------------------------------------------------------------


@dataclass(eq=False)
class _Job:
    state_db: Any
    router: Any
    session_id: str
    unit_id: str
    roots: tuple[Path, ...]
    ready_at: float
    attempt: int = 0
    det_done: bool = False
    deferred: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def key(self) -> tuple[int, int, str]:
        return (id(self.state_db), id(self.router), self.session_id)


class _Checker:
    """The queue and its worker. Time is injectable (``clock``, ``window_s``, ``retry_s``) for tests;
    ``threaded=False`` leaves draining to :meth:`process_due`."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        window_s: float = BATCH_WINDOW_S,
        retry_s: float = RETRY_S,
        governor: Callable[[], Any] | None = None,
        threaded: bool = True,
    ) -> None:
        self._clock = clock
        self._window = float(window_s)
        self._retry = float(retry_s)
        self._governor = governor
        self._threaded = threaded
        self._cond = threading.Condition()
        self._jobs: list[_Job] = []
        self._thread: threading.Thread | None = None
        self._stop = False
        self._busy = False
        self._unsubscribe: Callable[[], None] | None = None

    # -- enqueue ------------------------------------------------------------------------------------

    def schedule(self, state_db: Any, router: Any, session_id: str, unit_id: str, roots: Sequence[Path]) -> None:
        now = self._clock()
        job = _Job(state_db, router, str(session_id), str(unit_id), tuple(Path(r) for r in roots), now + self._window)
        with self._cond:
            if any(j.key() == job.key() and j.unit_id == job.unit_id for j in self._jobs):
                return  # already queued
            self._jobs.append(job)
            self._cond.notify_all()
        if self._threaded:
            self._ensure_thread()

    def pending(self) -> int:
        with self._cond:
            return len(self._jobs) + (1 if self._busy else 0)

    # -- governor -------------------------------------------------------------------------------------

    def _gov(self) -> Any:
        return self._governor() if self._governor is not None else usage_governor.get_governor()

    def _level(self) -> Any:
        try:
            return self._gov().current().level
        except Exception:  # noqa: BLE001 - fail open, like admits_new_work
            logger.debug("contract checker: governor read failed; treating as ok", exc_info=True)
            return usage_governor.UsageLevel.OK

    def _subscribe_once(self) -> None:
        if self._unsubscribe is not None:
            return
        try:
            self._unsubscribe = self._gov().subscribe(self._on_governor_event)
        except Exception:  # noqa: BLE001
            logger.debug("contract checker: governor subscribe failed; the retry timer still runs", exc_info=True)

    def _on_governor_event(self, _event: Any) -> None:
        now = self._clock()
        with self._cond:
            for j in self._jobs:
                if j.deferred:
                    j.ready_at = min(j.ready_at, now)
            self._cond.notify_all()

    # -- thread ---------------------------------------------------------------------------------------

    def _ensure_thread(self) -> None:
        with self._cond:
            if self._stop or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(target=self._loop, name="contract-checker", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            with self._cond:
                if self._stop:
                    return
                now = self._clock()
                due = [j.ready_at for j in self._jobs]
                if not due or min(due) > now:
                    timeout = None if not due else max(0.01, min(due) - now)
                    self._cond.wait(timeout)
                    continue
            try:
                self.process_due()
            except Exception:  # noqa: BLE001 - the worker must survive anything
                logger.exception("contract checker: worker pass failed")

    def shutdown(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        if self._unsubscribe is not None:
            try:
                self._unsubscribe()
            except Exception:  # noqa: BLE001
                pass
            self._unsubscribe = None

    # -- one pass -------------------------------------------------------------------------------------

    def _take_batch(self, now: float) -> list[_Job]:
        with self._cond:
            due = sorted((j for j in self._jobs if j.ready_at <= now), key=lambda j: j.ready_at)
            if not due:
                return []
            head = due[0]
            batch = [j for j in self._jobs if j.key() == head.key() and j.ready_at <= head.ready_at + self._window]
            for j in batch:
                self._jobs.remove(j)
            self._busy = True
            return batch

    def _requeue(self, jobs: Sequence[_Job]) -> None:
        with self._cond:
            self._jobs.extend(jobs)
            self._cond.notify_all()

    def process_due(self) -> int:
        """Run every batch that is due now; return how many batches ran. Never raises."""
        ran = 0
        while True:
            batch = self._take_batch(self._clock())
            if not batch:
                return ran
            try:
                self._run_batch(batch)
            except Exception:  # noqa: BLE001
                logger.exception("contract checker: batch failed")
            finally:
                with self._cond:
                    self._busy = False
                    self._cond.notify_all()
            ran += 1

    def _load(self, job: _Job) -> _Unit | None:
        try:
            check = job.state_db.ledger_unit_check_input(job.session_id, job.unit_id)
        except Exception:  # noqa: BLE001
            logger.warning("contract checker: cannot load unit %s", job.unit_id, exc_info=True)
            return None
        return _as_unit(check, job.unit_id)

    def _write(self, job: _Job, verdicts: Sequence[LedgerVerdictCreate]) -> None:
        if not verdicts:
            return
        try:
            n = job.state_db.add_ledger_verdicts(job.session_id, list(verdicts))
            STATS["verdicts"] += int(n or 0)
        except Exception:  # noqa: BLE001
            logger.warning("contract checker: writing verdicts for unit %s failed", job.unit_id, exc_info=True)

    def _skip(
        self,
        job: _Job,
        unit: _Unit,
        reason: str,
        det: Mapping[str, str],
        criteria: Sequence[_Criterion] | None = None,
    ) -> None:
        """Settle ``criteria`` (default: every unsettled one) with pass ``skip``: ``unknown``, except that
        a criterion the deterministic pass found unmet stays ``unmet`` (the newer skip node must not
        hide that)."""
        self._write(
            job,
            [
                _verdict(c.id, "unmet", "skip", f"{reason} {det[c.id]}", unit.round)
                if c.id in det
                else _verdict(c.id, "unknown", "skip", reason, unit.round)
                for c in (unit.unsettled() if criteria is None else criteria)
            ],
        )

    def _run_batch(self, batch: Sequence[_Job]) -> None:
        loaded: list[tuple[_Job, _Unit, tuple[_Criterion, ...], dict[str, bool | None], dict[str, str]]] = []
        units = [(job, unit) for job in batch if (unit := self._load(job)) is not None]
        # An open-unit check queued before the switch-over yields to that unit's closed check.
        closed = {unit.contract_id for _job, unit in units if not unit.round}
        for job, unit in units:
            if unit.round and unit.contract_id in closed:
                continue
            existence = _existence(unit, job.roots)
            det = _det_reasons(unit, existence, job.roots)
            if not job.det_done:
                job.det_done = True
                self._write(job, [_verdict(cid, "unmet", "det", r, unit.round) for cid, r in det.items()])
            unsettled = unit.unsettled()
            if unsettled:
                loaded.append((job, unit, unsettled, existence, det))
        if not loaded:
            return

        level = self._level()
        if level >= usage_governor.UsageLevel.HARD:
            STATS["skipped"] += 1
            for job, unit, _crit, _ex, det in loaded:
                self._skip(job, unit, REASON_HARD, det)
            return
        if level >= usage_governor.UsageLevel.SOFT:
            STATS["deferred"] += 1
            self._subscribe_once()
            later = self._clock() + self._retry
            for job, *_ in loaded:
                job.deferred = True
                job.ready_at = later
            self._requeue([job for job, *_ in loaded])
            return

        head = loaded[0][0]
        payload = _payload([(u, crit, ex, det) for _, u, crit, ex, det in loaded])
        STATS["calls"] += 1
        try:
            parsed = _verdict_call(head.router, payload, [len(c) for _, _, c, _, _ in loaded])
        except Exception:  # noqa: BLE001 - provider error or bad reply: retry once, then skip
            STATS["failures"] += 1
            logger.warning(
                "contract checker: verdict call failed (attempt %d) for %d unit(s)",
                head.attempt + 1,
                len(loaded),
                exc_info=True,
            )
            retry = [job for job, *_ in loaded if job.attempt == 0]
            for job, unit, _crit, _ex, det in loaded:
                if job.attempt > 0:
                    self._skip(job, unit, REASON_FAILED, det)
            later = self._clock() + self._retry
            for job in retry:
                job.attempt += 1
                job.deferred = False
                job.ready_at = later
            self._requeue(retry)
            return

        for i, (job, unit, crit, _ex, det) in enumerate(loaded):
            verdicts = [
                _verdict(c.id, parsed[(i, j)][0], "llm", parsed[(i, j)][1], unit.round)
                for j, c in enumerate(crit)
                if (i, j) in parsed
            ]
            self._write(job, verdicts)
            # A criterion the reply left out is settled now, never left pending for a sweep to re-send.
            omitted = [c for j, c in enumerate(crit) if (i, j) not in parsed]
            if omitted:
                self._skip(job, unit, REASON_OMITTED, det, omitted)


def _verdict_call(
    router: Any, payload: Mapping[str, Any], shape: Sequence[int]
) -> dict[tuple[int, int], tuple[str, str]]:
    """One verdict call through the router contract; raises on a provider error or an unusable reply.

    ``structured=`` lets the router pick enforced structured output or schema-in-prompt from the
    provider's capabilities. An ENFORCED reply that yields no verdict object (the provider returned
    neither a validated object nor parseable text) is re-asked once, at once, on the schema-in-prompt
    path; a bad schema-in-prompt reply raises into the caller's retry-then-skip handling."""
    request = {
        "role": "contract",
        "system": system_prompt(),
        "messages": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "structured": verdict_schema(),
    }
    resp = router.send(**request)
    try:
        return parse_reply(resp, shape)
    except ValueError:
        mode = getattr(resp, "structured_mode", "")
        if mode not in ("native", "output_format"):
            raise
        logger.warning("contract checker: enforced (%s) verdict reply unusable; re-asking in prompt mode", mode)
    STATS["calls"] += 1
    return parse_reply(router.send(**request, structured_enforce=False), shape)


# -- module API ------------------------------------------------------------------------------------

_instance_lock = threading.Lock()
_instance: _Checker | None = None


def _checker() -> _Checker:
    global _instance  # noqa: PLW0603
    with _instance_lock:
        if _instance is None:
            _instance = _Checker()
        return _instance


def _install_for_tests(checker: _Checker) -> _Checker:
    """Replace the process checker (tests drive a ``threaded=False`` one with a fake clock)."""
    global _instance  # noqa: PLW0603
    with _instance_lock:
        old, _instance = _instance, checker
    if old is not None and old is not checker:
        old.shutdown()
    return checker


def _roots(evidence_roots: Sequence[Path] | None) -> tuple[Path, ...]:
    roots = [Path(r) for r in (evidence_roots or ()) if r]
    return tuple(roots) if roots else (Path(os.getcwd()),)


def schedule_unit_check(
    *, state_db: Any, router: Any, session_id: str, unit_id: str, evidence_roots: Sequence[Path]
) -> None:
    """Queue a met/unmet check for a closed unit (its ``unit`` id) or for the open unit (its contract
    id). Returns at once; never raises."""
    try:
        _checker().schedule(state_db, router, session_id, unit_id, _roots(evidence_roots))
    except Exception:  # noqa: BLE001
        logger.warning("contract checker: could not schedule unit %s", unit_id, exc_info=True)


def sweep_pending(*, state_db: Any, router: Any, session_id: str, evidence_roots: Sequence[Path]) -> int:
    """Re-queue every unit of the session still lacking an ``llm``/``skip`` verdict. Never raises."""
    try:
        unit_ids = list(state_db.ledger_units_pending_check(session_id) or ())
    except Exception:  # noqa: BLE001
        logger.warning("contract checker: pending sweep failed for %s", session_id, exc_info=True)
        return 0
    for unit_id in unit_ids:
        schedule_unit_check(
            state_db=state_db, router=router, session_id=session_id, unit_id=unit_id, evidence_roots=evidence_roots
        )
    return len(unit_ids)


def shutdown_for_tests() -> None:
    """Stop the worker, drop the queue and reset counters."""
    global _instance  # noqa: PLW0603
    with _instance_lock:
        old, _instance = _instance, None
    if old is not None:
        old.shutdown()
    for k in STATS:
        STATS[k] = 0


__all__ = [
    "BATCH_WINDOW_S",
    "REASON_FAILED",
    "REASON_HARD",
    "REASON_MISSING",
    "REASON_OMITTED",
    "RETRY_S",
    "deterministic_verdicts",
    "parse_reply",
    "parse_verdict_object",
    "parse_verdicts",
    "pointer_exists",
    "schedule_unit_check",
    "shutdown_for_tests",
    "sweep_pending",
    "system_prompt",
    "verdict_schema",
]

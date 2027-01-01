"""TelemetryLogger — JSONL-based LLM call telemetry for SCIGENT v2.

Activated by setting SCIGENT_TELEMETRY_ENABLE=1 in ~/.scigent/.env.
Output directory is controlled by SCIGENT_TELEMETRY_LOG_PATH (defaults to SCIGENT_HOME/telemetry).

Each run produces two files stamped with the process start time:
  trace_YYYYMMDD_HHMMSS.jsonl   — raw event stream
  report_YYYYMMDD_HHMMSS.md     — aggregate markdown report (written at exit)

Each LLM call produces an ``llm_pre_call`` / ``llm_post_call`` pair.
Each tool execution produces a ``tool_pre_call`` / ``tool_post_call`` pair.
All pairs are linked by a shared ``call_id`` UUID.

By default only *previews* of prompt/response/tool bodies are logged (``system_preview`` 300c,
``args_preview`` 500c, ``*_chars`` counts). obs5 (SOFT-1710) adds an opt-in **verbose** mode
(``SCIGENT_TELEMETRY_VERBOSE=1``) that additionally captures the FULL bodies — ``system_full`` /
``messages_full`` / ``text_full`` / ``args_full`` / ``result_full``. Full bodies are a
PII/secret surface, so every full body is run through :func:`scigent.telemetry.redact.redact_secrets`
before it is written; the secret classes that fired are recorded (never their values) under
``redaction_findings``. Verbose is OFF by default and, when off, the JSONL output is byte-identical
to before this mode existed.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scigent.telemetry.genai import bound_media as _bound_media  # shrink base64 images in reported bodies

# ---------------------------------------------------------------------------
# Report dataclass
# ---------------------------------------------------------------------------


@dataclass
class TelemetryReport:
    """Computed aggregate view over a telemetry JSONL file."""

    source: str
    total_calls: int

    # Token totals
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    total_cache_create_tokens: int

    # Derived rates (0.0 when denominator is zero)
    cache_hit_rate: float  # cache_read / (input + cache_read)
    cache_write_rate: float  # cache_create / (input + cache_read + cache_create)

    # Cost
    total_usd: float
    avg_usd_per_call: float

    # LLM latency (ms)
    avg_latency_ms: float
    p50_latency_ms: float
    p95_latency_ms: float

    # LLM throughput and context utilization
    avg_throughput_tokens_per_sec: float  # output_tokens / latency_s
    avg_context_utilization: float  # (input + cache_read + cache_create) / model_context_window
    p95_context_utilization: float

    # LLM behavioral
    stop_reason_counts: dict[str, int]
    avg_tool_calls_per_turn: float
    avg_output_tokens: float

    # Tool call stats
    total_tool_calls: int
    tool_success_rate: float
    avg_tool_latency_ms: float
    p95_tool_latency_ms: float
    error_bucket_counts: dict[str, int] = field(default_factory=dict)
    by_tool: dict[str, dict[str, Any]] = field(default_factory=dict)

    # LLM breakdowns
    by_role: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_provider: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_model: dict[str, dict[str, Any]] = field(default_factory=dict)

    # Role routing table: role → (model, provider) derived from observed calls
    role_routing: dict[str, tuple[str, str]] = field(default_factory=dict)

    # Per-breakpoint hit rate: {label: hit_rate}. Empty if no call carried breakpoint hits.
    cache_breakpoint_hit_rate: dict[str, float] = field(default_factory=dict)

    def to_markdown(self, fig_paths: tuple[Path, Path, Path, Path] | None = None) -> str:
        lines: list[str] = []
        _h = lines.append

        _h("# SCIGENT Telemetry Report")
        _h("")
        _h(f"**Source:** `{self.source}`")
        _h("")

        if self.role_routing:
            _h("## Role Routing")
            _h("")
            _h("| Role | Model | Provider |")
            _h("|------|-------|----------|")
            for role, (model, provider) in sorted(self.role_routing.items()):
                _h(f"| {role} | {model} | {provider} |")
            _h("")

        _h("## Tokens")
        _h("")
        _h("| Metric | Value |")
        _h("|--------|-------|")
        _h(f"| Input | {self.total_input_tokens:,} |")
        _h(f"| Output | {self.total_output_tokens:,} |")
        _h(f"| Cache read | {self.total_cache_read_tokens:,} |")
        _h(f"| Cache create | {self.total_cache_create_tokens:,} |")
        _h(f"| Cache hit rate | {self.cache_hit_rate:.1%} |")
        _h(f"| Cache write rate | {self.cache_write_rate:.1%} |")
        _h("")

        if self.cache_breakpoint_hit_rate:
            _h("### Cache Breakpoints")
            _h("")
            _h("| Breakpoint | Hit Rate |")
            _h("|------------|----------|")
            for lbl, rate in self.cache_breakpoint_hit_rate.items():
                _h(f"| {lbl} | {rate:.1%} |")
            _h("")

        _h("## Cost")
        _h("")
        _h("| Metric | Value |")
        _h("|--------|-------|")
        _h(f"| Total USD | ${self.total_usd:.4f} |")
        _h(f"| Avg USD / call | ${self.avg_usd_per_call:.4f} |")
        _h("")

        _h("## LLM Latency & Throughput")
        _h("")
        _h("| Metric | Value |")
        _h("|--------|-------|")
        _h(f"| Avg latency | {self.avg_latency_ms:,.0f} ms |")
        _h(f"| p50 latency | {self.p50_latency_ms:,.0f} ms |")
        _h(f"| p95 latency | {self.p95_latency_ms:,.0f} ms |")
        _h(f"| Avg throughput | {self.avg_throughput_tokens_per_sec:.1f} tok/s |")
        _h("")

        _h("## LLM Behavior")
        _h("")
        _h("| Metric | Value |")
        _h("|--------|-------|")
        _h(f"| Total calls | {self.total_calls} |")
        _h(f"| Avg output tokens | {self.avg_output_tokens:.1f} |")
        _h(f"| Avg tool calls / turn | {self.avg_tool_calls_per_turn:.2f} |")
        _h(f"| Avg context utilization | {self.avg_context_utilization:.1%} |")
        _h(f"| p95 context utilization | {self.p95_context_utilization:.1%} |")
        _h("")

        if self.stop_reason_counts:
            _h("### Stop Reasons")
            _h("")
            _h("| Reason | Count |")
            _h("|--------|-------|")
            for reason, count in sorted(self.stop_reason_counts.items(), key=lambda x: -x[1]):
                _h(f"| {reason} | {count} |")
            _h("")

        _h("## Tool Calls")
        _h("")
        _h("| Metric | Value |")
        _h("|--------|-------|")
        _h(f"| Total | {self.total_tool_calls} |")
        _h(f"| Success rate | {self.tool_success_rate:.1%} |")
        _h(f"| Avg latency | {self.avg_tool_latency_ms:,.0f} ms |")
        _h(f"| p95 latency | {self.p95_tool_latency_ms:,.0f} ms |")
        _h("")

        failures = {k: v for k, v in self.error_bucket_counts.items() if v > 0}
        if failures:
            _h("### Failure Buckets")
            _h("")
            _h("| Bucket | Count |")
            _h("|--------|-------|")
            for bucket, count in sorted(failures.items(), key=lambda x: -x[1]):
                _h(f"| {bucket} | {count} |")
            _h("")

        if self.by_tool:
            _h("### By Tool")
            _h("")
            _h("| Tool | Calls | Success | Avg Latency | p95 Latency |")
            _h("|------|-------|---------|-------------|-------------|")
            for name, s in sorted(self.by_tool.items(), key=lambda x: -x[1]["calls"]):
                _h(
                    f"| {name} | {s['calls']} | {s['success_rate']:.0%} | {s['avg_latency_ms']:.0f} ms | {s['p95_latency_ms']:.0f} ms |"
                )
            _h("")

        for label, breakdown in [("Role", self.by_role), ("Provider", self.by_provider), ("Model", self.by_model)]:
            if not breakdown:
                continue
            _h(f"## By {label}")
            _h("")
            _h(f"| {label} | Calls | Input | Output | Cache Hit | Cache Write | USD | Avg Latency |")
            _h("|" + "|".join(["---"] * 8) + "|")
            for name, s in sorted(breakdown.items()):
                _h(
                    f"| {name} | {s['calls']} | {s['input_tokens']:,} | {s['output_tokens']:,} | {s['cache_hit_rate']:.1%} | {s['cache_write_rate']:.1%} | ${s['usd']:.4f} | {s['avg_latency_ms']:.0f} ms |"
                )
            _h("")

        if fig_paths is not None:
            cost_path, tok_path, cache_path, bp_path = fig_paths
            _h("## Figures")
            _h("")
            _h(f"![Cost]({cost_path.name})")
            _h("")
            _h(f"![Token Composition]({tok_path.name})")
            _h("")
            _h(f"![Cache Rates]({cache_path.name})")
            _h("")
            _h(f"![Cache Breakpoint Hit Rate]({bp_path.name})")
            _h("")

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Logger
# ---------------------------------------------------------------------------

_DRAIN_THRESHOLD = 16  # flush to disk after this many buffered lines


class TelemetryLogger:
    """Append-only JSONL writer for LLM call events and tool call events.

    One instance per process run. File names include the process start timestamp
    so concurrent or same-day runs don't overwrite each other.
    A markdown report is written to the same directory at process exit via atexit.

    Writes are buffered in memory and drained to a persistent file handle either
    when the buffer reaches _DRAIN_THRESHOLD lines or at write_report() time.
    The lock serializes both buffer pushes and drain+flush operations.
    """

    def __init__(self, log_dir: str | Path, *, verbose: bool = False, identity: Any = None) -> None:
        now = datetime.now(timezone.utc)
        date_str = now.strftime("%Y%m%d")
        self._stamp = now.strftime("%Y%m%d_%H%M%S")
        self._run_dir = Path(log_dir) / date_str / self._stamp
        # The verbose JSONL can hold full bodies (PII + any regex-missed secret), so keep the run
        # dir and its files owner-only. mkdir's mode is masked by the process umask and parents
        # created by parents=True are NOT restricted, so chmod the leaf dir explicitly after.
        self._run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._run_dir, 0o700)
        self._log_path = self._run_dir / f"trace_{self._stamp}.jsonl"
        self._report_path = self._run_dir / f"report_{self._stamp}.md"
        self._buf: list[str] = []
        self._lock = threading.Lock()
        self._fh = open(self._log_path, "a", encoding="utf-8")  # noqa: SIM115
        os.chmod(self._log_path, 0o600)
        # obs5 (SOFT-1710): when True, additionally capture full (redacted) bodies. OFF by default
        # ⇒ preview-only, byte-identical JSONL to before verbose mode existed.
        self._verbose = verbose
        # obs5 (SOFT-1836): optional identity denylist (a duck-typed object exposing ``.entries``)
        # of SCIGENT's OWN live secret literals, threaded into every redact_secrets(...) call so
        # verbose bodies are identity-scrubbed in addition to shape-scrubbed. ``None`` (the default,
        # so existing constructions are unaffected) ⇒ shape-only, byte-identical redaction.
        self._identity = identity
        atexit.register(self.write_report)

    def set_identity(self, identity: Any) -> None:
        """Swap the identity denylist in place (obs5, SOFT-1836).

        The router calls this after an in-process secret rotation rebuilds the denylist, so a
        rotated value is picked up before the next egress. A plain attribute assignment — every
        redact call reads ``self._identity`` at call time, so the new denylist takes effect on the
        next body/preview/error without touching :mod:`scigent.telemetry.redact`.
        """
        self._identity = identity

    def _redact_text(self, text: str) -> str:
        """Return ``text`` with secrets masked, via :func:`scigent.telemetry.redact.redact_secrets`.

        The import is lazy: redact → scigent.kernel.content_guard triggers the kernel package init
        (agent → router → scigent.telemetry), which would cycle at module-load time. Deferring to
        first use mirrors db.py's lazy content_guard import and keeps module load cycle-free.
        Clean text passes through unchanged.
        """
        from scigent.telemetry.redact import redact_secrets

        return redact_secrets(text, identity=self._identity).cleaned

    def _redacted_bodies(self, bodies: dict[str, str]) -> dict[str, Any]:
        """obs5 helper: redact each ``{field_name: raw_text}`` body and return the ``*_full``
        fields plus a de-duplicated, sorted ``redaction_findings`` list of the secret classes
        that fired (values are never recorded). Returns ``{}`` when verbose is off, so callers
        can ``dict``-merge unconditionally without changing the non-verbose payload.
        """
        if not self._verbose:
            return {}
        # Same lazy import as _redact_text (see there). We need the findings list here, so we
        # call redact_secrets directly rather than through _redact_text.
        from scigent.telemetry.redact import redact_secrets

        out: dict[str, Any] = {}
        fired: set[str] = set()
        for name, raw in bodies.items():
            r = redact_secrets(raw, identity=self._identity)
            out[name] = r.cleaned
            fired.update(f.finding_id for f in r.findings)
        if fired:
            out["redaction_findings"] = sorted(fired)
        return out

    def new_call_id(self) -> str:
        return str(uuid.uuid4())

    # -----------------------------------------------------------------------
    # LLM call hooks
    # -----------------------------------------------------------------------

    def log_pre_call(
        self,
        *,
        call_id: str,
        role: str,
        provider: str,
        model: str,
        effort: str,
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        session_id: str | None = None,
        turn_id: int | None = None,
        trace_id: str = "",
        parent_span_id: str | None = None,
    ) -> None:
        system_text = system if isinstance(system, str) else _extract_system_text(system)
        self._append(
            {
                "event": "llm_pre_call",
                "call_id": call_id,
                "timestamp": _utcnow(),
                "role": role,
                "provider": provider,
                "model": model,
                "effort": effort,
                "message_count": len(messages),
                "tool_count": len(tools) if tools else 0,
                "tool_names": [t.get("name") for t in (tools or [])],
                "system_chars": len(system_text),
                # Redact the FULL text first, THEN slice, so a secret straddling the 300-char
                # boundary is fully masked rather than truncated mid-token and leaked. Runs
                # whenever telemetry is on (previews are always written), not just in verbose mode.
                "system_preview": self._redact_text(system_text)[:300],
                "max_tokens": max_tokens,
                # obs1 (SOFT-1706): correlation ids so an LLM event stitches to its tool
                # events (session/turn) and to one turn's trace tree (trace_id/parent).
                "session_id": session_id,
                "turn_id": turn_id,
                "trace_id": trace_id,
                "parent_span_id": parent_span_id,
                # bound_media: shrink any base64 image payload to a tiny prefix+suffix BEFORE dumping
                # so messages_full never carries a multi-MB rendered image (SOFT-2139) — mirrors the
                # flatten_content path the DD/OTel sinks use.
                **self._redacted_bodies(
                    {"system_full": system_text, "messages_full": json.dumps(_bound_media(messages), default=str)}
                ),
            }
        )

    def log_post_call(
        self,
        *,
        call_id: str,
        stop_reason: str | None,
        tool_calls: list[dict[str, Any]],
        usage: dict[str, int],
        usd: float,
        latency_ms: float,
        text_chars: int,
        cache_breakpoint_hits: list[dict[str, Any]] | None = None,
        provider_quality: dict[str, Any] | None = None,
        session_id: str | None = None,
        turn_id: int | None = None,
        trace_id: str = "",
        parent_span_id: str | None = None,
        text: str | None = None,
        success: bool = True,
        error: str | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "event": "llm_post_call",
            "call_id": call_id,
            "timestamp": _utcnow(),
            "stop_reason": stop_reason,
            "tool_calls_count": len(tool_calls),
            "tool_call_names": [tc.get("name") for tc in tool_calls],
            "input_tokens": usage.get("input", 0),
            "output_tokens": usage.get("output", 0),
            "cache_read_tokens": usage.get("cache_read", 0),
            "cache_create_tokens": usage.get("cache_create", 0),
            "usd": usd,
            "latency_ms": round(latency_ms, 1),
            "text_chars": text_chars,
            "cache_breakpoint_hits": cache_breakpoint_hits or [],
            "session_id": session_id,
            "turn_id": turn_id,
            "trace_id": trace_id,
            "parent_span_id": parent_span_id,
            **self._redacted_bodies({"text_full": text or ""}),
        }
        # S1 (SOFT-2059): a failed LLM call (provider/cost-math raise at the router) now emits a Post
        # so the always-on JSONL sink records the failure too — else JSONL shows a phantom-green
        # post_call while OTel/DD mark it errored, the exact sink-disagreement S1 removes. Added ONLY
        # on failure so a successful record stays byte-identical. The error is redacted (it can echo a
        # provider auth header/key), parity with the OTel/DD span status.
        if not success:
            record["success"] = False
            record["error"] = self._redact_text(error) if error else None
        if provider_quality is not None:
            record["provider_quality"] = provider_quality
        self._append(record)

    # -----------------------------------------------------------------------
    # Tool call hooks
    # -----------------------------------------------------------------------

    def log_tool_pre_call(
        self,
        *,
        call_id: str,
        tool_name: str,
        args: dict[str, Any],
        session_id: str,
        turn_id: int,
        trace_id: str = "",
        parent_span_id: str | None = None,
    ) -> None:
        args_json = json.dumps(args, default=str)
        self._append(
            {
                "event": "tool_pre_call",
                "call_id": call_id,
                "timestamp": _utcnow(),
                "tool_name": tool_name,
                # Redact-then-slice (see log_pre_call): mask before truncating so a boundary-
                # straddling secret can't leak. Always written when telemetry is on.
                "args_preview": self._redact_text(args_json)[:500],
                "args_chars": len(args_json),
                "session_id": session_id,
                "turn_id": turn_id,
                # obs1 (SOFT-1706): trace_id groups this tool call with its turn's LLM
                # call; parent_span_id is that LLM call's call_id (the span that requested it).
                "trace_id": trace_id,
                "parent_span_id": parent_span_id,
                **self._redacted_bodies({"args_full": args_json}),
            }
        )

    def log_tool_post_call(
        self,
        *,
        call_id: str,
        success: bool,
        latency_ms: int,
        result_chars: int,
        error: str | None,
        trace_id: str = "",
        parent_span_id: str | None = None,
        result: str | None = None,
        cache_hit: bool | None = None,
        tokens_saved: int = 0,
        tokens_revealed: int = 0,
        cache_key: str = "",
        result_truncated: bool = False,
        result_chars_original: int = 0,
    ) -> None:
        row = {
            "event": "tool_post_call",
            "call_id": call_id,
            "timestamp": _utcnow(),
            "success": success,
            "latency_ms": latency_ms,
            "result_chars": result_chars,
            # obs5 (SOFT-1836): the error string is a secret surface too — an exception can echo a
            # connection string or an auth header. Run it through the SAME redactor the bodies use
            # (shape + identity) before persisting; ``None`` passes through unchanged.
            "error": self._redact_text(error) if error else error,
            "trace_id": trace_id,
            "parent_span_id": parent_span_id,
            **self._redacted_bodies({"result_full": result or ""}),
        }
        # k4/k8 (SOFT-1721/1725): the tool-result-cache facts ride the tool's own Post span. Emit them into
        # the JSONL trace so cache efficiency is observable on the JSONL-only path (no OTLP) — the OTLP sink
        # already maps them. Written ONLY when meaningful so every non-cache tool_post line stays byte-identical
        # to before: ``cache_hit`` only when the cache was consulted (not None), the token counts only when
        # nonzero (a hit's saved / an expand drill's revealed), ``cache_key`` only when set (hit/put).
        if cache_hit is not None:
            row["cache_hit"] = cache_hit
        if tokens_saved:
            row["tokens_saved"] = tokens_saved
        if tokens_revealed:
            row["tokens_revealed"] = tokens_revealed
        if cache_key:
            row["cache_key"] = cache_key
        # D10 (SOFT-2164): record the lossy-cap facts ONLY when the cap fired, so every non-truncated
        # tool_post line stays byte-identical to before (same discipline as the cache facts above).
        if result_truncated:
            row["result_truncated"] = True
            row["result_chars_original"] = result_chars_original
        self._append(row)

    # -----------------------------------------------------------------------
    # Embedding call hooks (emb2, SOFT-1730) — a metered OpenAI embeddings call,
    # kept distinct from llm_* events so per-model LLM aggregations ignore them.
    # -----------------------------------------------------------------------

    def log_embedding_pre_call(self, *, call_id: str, model: str, input_count: int) -> None:
        self._append(
            {
                "event": "embedding_pre_call",
                "call_id": call_id,
                "timestamp": _utcnow(),
                "model": model,
                "input_count": input_count,
            }
        )

    def log_embedding_post_call(
        self,
        *,
        call_id: str,
        model: str,
        input_tokens: int,
        usd: float,
        latency_ms: float,
        vector_count: int,
    ) -> None:
        self._append(
            {
                "event": "embedding_post_call",
                "call_id": call_id,
                "timestamp": _utcnow(),
                "model": model,
                "input_tokens": input_tokens,
                "usd": usd,
                "latency_ms": round(latency_ms, 1),
                "vector_count": vector_count,
            }
        )

    def _append(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry) + "\n"
        with self._lock:
            self._buf.append(line)
            if len(self._buf) >= _DRAIN_THRESHOLD:
                self._drain_locked()

    def _drain_locked(self) -> None:
        """Write buffered lines to disk. Must be called with self._lock held."""
        self._fh.writelines(self._buf)
        self._fh.flush()
        self._buf.clear()

    def flush(self) -> None:
        """Drain any remaining buffer to disk."""
        with self._lock:
            if self._buf:
                self._drain_locked()

    # -----------------------------------------------------------------------
    # Report writing
    # -----------------------------------------------------------------------

    def write_report(self) -> None:
        """Flush buffer, aggregate the run's trace, and write the markdown report.

        Called automatically at process exit via atexit.
        """
        self.flush()
        with self._lock:
            if not self._fh.closed:
                self._fh.close()
        report = TelemetryLogger.aggregate(self._log_path)
        try:
            from scigent.telemetry.figures import gen_figures

            fig_paths = gen_figures(report, self._run_dir, self._stamp)
        except Exception:
            fig_paths = None
        self._report_path.write_text(report.to_markdown(fig_paths=fig_paths), encoding="utf-8")
        os.chmod(self._report_path, 0o600)

    # -----------------------------------------------------------------------
    # Aggregate reporting
    # -----------------------------------------------------------------------

    @classmethod
    def aggregate(cls, trace_path: str | Path) -> TelemetryReport:
        """Read a trace ``.jsonl`` file and return a computed ``TelemetryReport``.

        Only reads and computes — no file writing.
        """
        path = Path(trace_path)

        if not path.exists():
            return _empty_report(str(path))

        llm_pre_by_id: dict[str, dict[str, Any]] = {}
        tool_pre_by_id: dict[str, dict[str, Any]] = {}
        llm_post_calls: list[dict[str, Any]] = []
        tool_post_calls: list[dict[str, Any]] = []

        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                entry = json.loads(line)
                event = entry.get("event")
                if event == "llm_pre_call":
                    llm_pre_by_id[entry["call_id"]] = entry
                elif event == "llm_post_call":
                    llm_post_calls.append(entry)
                elif event == "tool_pre_call":
                    tool_pre_by_id[entry["call_id"]] = entry
                elif event == "tool_post_call":
                    tool_post_calls.append(entry)

        if not llm_post_calls and not tool_post_calls:
            return _empty_report(str(path))

        # Enrich post_calls with context from their matching pre_call.
        for post in llm_post_calls:
            pre = llm_pre_by_id.get(post["call_id"], {})
            post["role"] = pre.get("role", "unknown")
            post["provider"] = pre.get("provider", "unknown")
            post["model"] = pre.get("model", "unknown")
            post["effort"] = pre.get("effort", "unknown")
            post["max_tokens"] = pre.get("max_tokens", 0)

        for post in tool_post_calls:
            pre = tool_pre_by_id.get(post["call_id"], {})
            post["tool_name"] = pre.get("tool_name", "unknown")

        # --- LLM aggregates ---
        n = len(llm_post_calls)
        total_input = sum(e["input_tokens"] for e in llm_post_calls)
        total_output = sum(e["output_tokens"] for e in llm_post_calls)
        total_cache_read = sum(e["cache_read_tokens"] for e in llm_post_calls)
        total_cache_create = sum(e["cache_create_tokens"] for e in llm_post_calls)
        total_usd = sum(e["usd"] for e in llm_post_calls)
        llm_latencies = [e["latency_ms"] for e in llm_post_calls]
        tool_counts = [e["tool_calls_count"] for e in llm_post_calls]

        cache_denom = total_input + total_cache_read
        cache_hit_rate = total_cache_read / cache_denom if cache_denom else 0.0
        cache_write_denom = total_input + total_cache_read + total_cache_create
        cache_write_rate = total_cache_create / cache_write_denom if cache_write_denom else 0.0

        # Per-breakpoint hit rates (insertion order preserved via dict)
        bp_hits: dict[str, list[int]] = {}
        for e in llm_post_calls:
            for h in e.get("cache_breakpoint_hits") or []:
                bp_hits.setdefault(h["label"], []).append(1 if h["hit"] else 0)
        cache_breakpoint_hit_rate = {lbl: sum(hits) / len(hits) for lbl, hits in bp_hits.items()}

        throughputs = [e["output_tokens"] / (e["latency_ms"] / 1000) for e in llm_post_calls if e["latency_ms"] > 0]
        # Context utilization = total prompt tokens (input + cache_read + cache_create)
        # against the model's input context window. ``max_tokens`` from the pre_call
        # is the OUTPUT cap, not the context window — using it here was a bug
        # (intent classifier sets max_tokens=16, dragging avg_utilization > 1000%).
        utilizations: list[float] = []
        for e in llm_post_calls:
            ctx = _context_window_for(e.get("model", ""))
            if ctx <= 0:
                continue
            total_prompt = e["input_tokens"] + e["cache_read_tokens"] + e["cache_create_tokens"]
            utilizations.append(total_prompt / ctx)

        stop_reason_counts: dict[str, int] = {}
        for e in llm_post_calls:
            r = e.get("stop_reason") or "unknown"
            stop_reason_counts[r] = stop_reason_counts.get(r, 0) + 1

        # --- Tool aggregates ---
        nt = len(tool_post_calls)
        tool_latencies = [e["latency_ms"] for e in tool_post_calls]
        tool_successes = [e["success"] for e in tool_post_calls]
        tool_success_rate = sum(tool_successes) / nt if nt else 0.0

        error_bucket_counts: dict[str, int] = {}
        for e in tool_post_calls:
            if not e["success"]:
                b = _bucket_error(e.get("error"))
                error_bucket_counts[b] = error_bucket_counts.get(b, 0) + 1

        return TelemetryReport(
            source=str(path),
            total_calls=n,
            total_input_tokens=total_input,
            total_output_tokens=total_output,
            total_cache_read_tokens=total_cache_read,
            total_cache_create_tokens=total_cache_create,
            cache_hit_rate=cache_hit_rate,
            cache_write_rate=cache_write_rate,
            total_usd=total_usd,
            avg_usd_per_call=total_usd / n if n else 0.0,
            avg_latency_ms=sum(llm_latencies) / n if n else 0.0,
            p50_latency_ms=_percentile(llm_latencies, 50),
            p95_latency_ms=_percentile(llm_latencies, 95),
            avg_throughput_tokens_per_sec=sum(throughputs) / len(throughputs) if throughputs else 0.0,
            avg_context_utilization=sum(utilizations) / len(utilizations) if utilizations else 0.0,
            p95_context_utilization=_percentile(utilizations, 95),
            stop_reason_counts=stop_reason_counts,
            avg_tool_calls_per_turn=sum(tool_counts) / n if n else 0.0,
            avg_output_tokens=total_output / n if n else 0.0,
            total_tool_calls=nt,
            tool_success_rate=tool_success_rate,
            avg_tool_latency_ms=sum(tool_latencies) / nt if nt else 0.0,
            p95_tool_latency_ms=_percentile(tool_latencies, 95),
            error_bucket_counts=error_bucket_counts,
            by_tool=_tool_breakdown(tool_post_calls),
            by_role=_llm_breakdown(llm_post_calls, "role"),
            by_provider=_llm_breakdown(llm_post_calls, "provider"),
            by_model=_llm_breakdown(llm_post_calls, "model"),
            role_routing={
                e["role"]: (e["model"], e["provider"])
                for e in llm_post_calls
                if e.get("role") and e.get("model") and e.get("provider")
            },
            cache_breakpoint_hit_rate=cache_breakpoint_hit_rate,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _llm_breakdown(post_calls: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in post_calls:
        groups.setdefault(e.get(key, "unknown"), []).append(e)

    result: dict[str, dict[str, Any]] = {}
    for name, entries in groups.items():
        inp = sum(e["input_tokens"] for e in entries)
        cr = sum(e["cache_read_tokens"] for e in entries)
        cc = sum(e["cache_create_tokens"] for e in entries)
        hit_denom = inp + cr
        write_denom = inp + cr + cc
        result[name] = {
            "calls": len(entries),
            "input_tokens": inp,
            "output_tokens": sum(e["output_tokens"] for e in entries),
            "cache_read_tokens": cr,
            "cache_create_tokens": cc,
            "cache_hit_rate": cr / hit_denom if hit_denom else 0.0,
            "cache_write_rate": cc / write_denom if write_denom else 0.0,
            "usd": sum(e["usd"] for e in entries),
            "avg_latency_ms": sum(e["latency_ms"] for e in entries) / len(entries),
        }
    return result


def _bucket_error(error: str | None) -> str:
    if not error:
        return "other"
    s = error.lower()
    if any(k in s for k in ("timeouterror", "timed out", "deadline exceeded", "timeout")):
        return "timeout"
    if any(k in s for k in ("ratelimiterror", "rate limit", "429", "too many requests")):
        return "rate_limit"
    if any(k in s for k in ("permissionerror", "access denied", "unauthorized", "forbidden")):
        return "permission"
    if any(k in s for k in ("filenotfounderror", "no such file", "not found", "404")):
        return "not_found"
    if any(k in s for k in ("jsondecodeerror", "parseerror", "invalid json", "validationerror", "invalid schema")):
        return "parse_error"
    if any(k in s for k in ("no tool named", "not registered", "unknown tool", "tool not found")):
        return "tool_not_registered"
    return "other"


def _tool_breakdown(tool_post_calls: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in tool_post_calls:
        groups.setdefault(e.get("tool_name", "unknown"), []).append(e)

    result: dict[str, dict[str, Any]] = {}
    for name, entries in groups.items():
        n = len(entries)
        latencies = [e["latency_ms"] for e in entries]
        buckets: dict[str, int] = {}
        for e in entries:
            if not e["success"]:
                b = _bucket_error(e.get("error"))
                buckets[b] = buckets.get(b, 0) + 1
        result[name] = {
            "calls": n,
            "success_rate": sum(e["success"] for e in entries) / n,
            "avg_latency_ms": sum(latencies) / n,
            "p95_latency_ms": _percentile(latencies, 95),
            "total_result_chars": sum(e["result_chars"] for e in entries),
            "error_buckets": buckets,
        }
    return result


# Model input context windows (in tokens) for the context_utilization metric.
# Keys match the ``model`` value recorded in pre_call events. Bracket-suffixed
# variants (e.g. ``"claude-opus-4-7[1m]"`` — Anthropic 1M-context beta flag)
# are stripped at lookup; the underlying capacity is the same. Add entries as
# new models are wired in; unknown models are excluded from the utilization
# average (same pattern as the prior ``max_tokens > 0`` filter).
_MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    # Anthropic — see https://platform.claude.com/docs/en/about-claude/models/overview
    "claude-opus-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    "claude-haiku-4-5": 200_000,
    "claude-haiku-4-5-20251001": 200_000,
    # OpenAI — gpt-5 family
    "gpt-5.6-sol": 400_000,
    "gpt-5.5": 400_000,
    "gpt-5": 400_000,
    "gpt-5-mini": 400_000,
}


def _context_window_for(model: str) -> int:
    """Return the model's input context window in tokens, or 0 if unknown.

    Strips trailing bracketed suffixes (e.g. ``[1m]``) used by the Anthropic
    provider to flag beta context modes — the underlying capacity is unchanged.
    Returning 0 signals "exclude from utilization average" to the caller.
    """
    return _model_table_value(_MODEL_CONTEXT_WINDOWS, model) or 0


# Model OUTPUT windows (max tokens the model may EMIT) — distinct from the INPUT context windows above.
# A caller that needs a safe upper bound on ``max_tokens`` (e.g. the checkpoint extractor) ``min()``s its
# own ceiling with this, so an over-large request can never 400. All current models are >= 16K, so this is
# a future-proofing clamp, not a behavior change today. Keys/suffix-stripping match _MODEL_CONTEXT_WINDOWS.
_MODEL_MAX_OUTPUT_TOKENS: dict[str, int] = {
    # Anthropic — see https://platform.claude.com/docs/en/about-claude/models/overview
    "claude-opus-5": 64_000,
    "claude-sonnet-5": 64_000,
    "claude-opus-4-8": 64_000,
    "claude-opus-4-7": 64_000,
    "claude-opus-4-6": 64_000,
    "claude-sonnet-4-6": 64_000,
    "claude-haiku-4-5": 64_000,
    "claude-haiku-4-5-20251001": 64_000,
    # OpenAI — gpt-5 family
    "gpt-5.6-sol": 128_000,
    "gpt-5.5": 128_000,
    "gpt-5": 128_000,
    "gpt-5-mini": 128_000,
}


def model_max_output_tokens(model: str, *, default: int = 0) -> int:
    """Return the model's max OUTPUT window in tokens, or ``default`` if the id is unknown.

    Strips a trailing bracketed beta suffix (e.g. ``[1m]``) before lookup — the output window is
    unaffected by the input-context beta. Callers use this to clamp a requested ``max_tokens`` to a
    value the model will accept (so an over-large cap can never 400 into a silent failure). An unknown
    id returns ``default`` so a newly-wired model degrades to the caller's own ceiling, never crashes.
    """
    value = _model_table_value(_MODEL_MAX_OUTPUT_TOKENS, model)
    return default if value is None else value


def _model_table_value(table: dict[str, int], model: str) -> int | None:
    """The entry for ``model`` with its suffix dropped and a CLI alias resolved to its concrete family."""
    from scigent.model.providers.model_catalog import family_lookup, resolve_model

    return family_lookup(table, resolve_model(model))


def _percentile(data: list[float], p: float) -> float:
    if not data:
        return 0.0
    s = sorted(data)
    idx = (len(s) - 1) * p / 100
    lo, hi = int(idx), min(int(idx) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def _empty_report(source: str) -> TelemetryReport:
    return TelemetryReport(
        source=source,
        total_calls=0,
        total_input_tokens=0,
        total_output_tokens=0,
        total_cache_read_tokens=0,
        total_cache_create_tokens=0,
        cache_hit_rate=0.0,
        cache_write_rate=0.0,
        total_usd=0.0,
        avg_usd_per_call=0.0,
        avg_latency_ms=0.0,
        p50_latency_ms=0.0,
        p95_latency_ms=0.0,
        avg_throughput_tokens_per_sec=0.0,
        avg_context_utilization=0.0,
        p95_context_utilization=0.0,
        stop_reason_counts={},
        avg_tool_calls_per_turn=0.0,
        avg_output_tokens=0.0,
        total_tool_calls=0,
        tool_success_rate=0.0,
        avg_tool_latency_ms=0.0,
        p95_tool_latency_ms=0.0,
        cache_breakpoint_hit_rate={},
    )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_system_text(blocks: list[dict[str, Any]]) -> str:
    return " ".join(b.get("text", "") for b in blocks if b.get("type") == "text")

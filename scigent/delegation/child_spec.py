"""A delegated child's lightweight runtime spec: its session row, prompt inputs, tool gate and tool surface."""

from __future__ import annotations

import functools
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ChildSpec:
    """Everything a Claude Code subagent child needs from SCIGENT, built without a kernel agent."""

    config: Any
    state_db: Any
    session_id: str
    parent_session_id: str
    agent_id: str
    manifest: Any
    tools: list[Any]
    brief_prefix: str
    access: Any
    user_id: str
    project_id: str
    user_id_int: int | None
    worker_model_override: str | None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    @classmethod
    def mint(
        cls,
        *,
        config: Any,
        state_db: Any,
        parent_session_id: str,
        agent_id: str,
        manifest: Any,
        tools: list[Any],
        brief_prefix: str,
        worker_runtime: Any,
    ) -> ChildSpec:
        """Insert the child's ``sessions`` row under its parent, create its home and return the spec."""
        from scigent.agents.registry import apply_tool_scope
        from scigent.profile.role import resolve_access_context
        from scigent.skills.exposure import visible_tool_specs
        from scigent.state.sessions import ensure_session_home

        identity = state_db.get_session_identity(parent_session_id)
        if identity is None:
            raise RuntimeError(f"delegate spawn: parent session not found: {parent_session_id!r}")
        access = resolve_access_context()
        scoped = apply_tool_scope(manifest, list(tools)) if manifest is not None else list(tools)
        session_id = state_db.create_session(
            parent_session_id=parent_session_id,
            spawn_kind="delegate",
            inherit_context=False,
            active_agent_id=agent_id,
            worker_effort_pin=getattr(worker_runtime, "effort", None),
            worker_model_pin=getattr(worker_runtime, "model", None),
        )
        home = ensure_session_home(session_id, config=config)
        state_db.set_session_home(session_id, home.relative_to(config.sessions_root).as_posix())
        row = state_db.get_session(session_id) or {}
        user_id_int = row.get("user_id")
        return cls(
            config=config,
            state_db=state_db,
            session_id=session_id,
            parent_session_id=parent_session_id,
            agent_id=agent_id,
            manifest=manifest,
            tools=visible_tool_specs(scoped, ctx=access),
            brief_prefix=brief_prefix,
            access=access,
            user_id=identity["user_id"],
            project_id=identity["project_id"],
            user_id_int=user_id_int if isinstance(user_id_int, int) else None,
            worker_model_override=(getattr(manifest, "model", None) or None) if manifest is not None else None,
        )

    @functools.cached_property
    def capability(self) -> Any:
        """The child's kernel capability posture."""
        from scigent.agents.capability_policy import resolve_capability

        return resolve_capability(self.manifest) if self.manifest is not None else None

    @functools.cached_property
    def skill_scope(self) -> Any:
        """The child's skill authority."""
        from scigent.skills.scope import SkillScope, UnscopedPolicy

        return SkillScope(access=self.access, manifest=self.manifest, unscoped=UnscopedPolicy.DENY)

    @functools.cached_property
    def router(self) -> Any:
        """A model router for the child's reviewer and tool-cache observer."""
        from scigent.model.router import ModelRouter

        return ModelRouter(config=self.config)

    @functools.cached_property
    def _cache_observer(self) -> Any:
        from scigent.kernel.tool_cache_obs import ToolCacheObserver, TurnTrace
        from scigent.profile import LocalProfile

        profile = LocalProfile(user_id=self.user_id, project_id=self.project_id)
        profile.user_id_int = self.user_id_int
        return ToolCacheObserver(
            router=self.router,
            state_db=self.state_db,
            config=self.config,
            profile=profile,
            session_id=self.session_id,
            trace=TurnTrace(),
        )

    def _skills_index(self) -> Any:
        from scigent.kernel.agent import get_skills_index

        return get_skills_index(self.config, user_id=self.user_id, project_id=self.project_id)

    def prompt_layer_inputs(self) -> Any:
        """The inputs of the child's composed system prompt, L10 included."""
        from scigent.kernel import prompt_assembly
        from scigent.memory.snapshot import build_snapshot

        skill_embed = tuple(self.manifest.skill_embed) if self.manifest is not None else ()
        snapshot = build_snapshot(
            persona=self.manifest.name if self.manifest is not None else self.agent_id,
            config=self.config,
            user_id=self.user_id,
            project_id=self.project_id,
            state_db=self.state_db,
        )
        return prompt_assembly.gather_prompt_layer_inputs(
            config=self.config,
            state_db=self.state_db,
            user_id_int=self.user_id_int,
            active_agent_id=self.agent_id,
            manifest=self.manifest,
            snapshot=snapshot,
            skill_index_factory=self._skills_index,
            skill_scope=self.skill_scope,
            skill_embed=skill_embed,
            embedded_skill_names=frozenset(skill_embed),
            advertised_tool_names=tuple(t.name for t in self.tools),
            access=self.access,
            system_prompt_extras=self.brief_prefix,
            session_id=self.session_id,
            role=self.access.role,
        )

    def reachable_specs(self, query_or_name: str) -> list[Any]:
        """The registry tools this child may reach through ``find_tools`` / ``request_tool``."""
        from scigent.kernel.agent import _reachable_lookup

        return _reachable_lookup(self.manifest, query_or_name, ctx=self.access)

    def tool_cache(self) -> Any:
        """The shared tool cache of the child's partition, bound to its authority, or None."""
        try:
            from scigent.tool_cache.authority import ToolAuthority
            from scigent.tool_cache.cache import AuthorityBoundCache, get_project_cache

            partition = get_project_cache(self.user_id, self.project_id, config=self.config, state_db=self.state_db)
            if partition is None:
                return None
            authority = ToolAuthority.build(access=self.access, persona_id=self.agent_id, manifest=self.manifest)
            return AuthorityBoundCache(partition_cache=partition, authority=authority)
        except Exception:  # noqa: BLE001
            logger.warning("child %s tool-cache resolution failed; running uncached", self.session_id, exc_info=True)
            return None

    def dispatch_kwargs(self) -> dict[str, Any]:
        """The worker dispatch handles of the child's ``DispatchContext``."""
        kw: dict[str, Any] = {
            "tool_cache_resolver": self.tool_cache,
            "on_expand": lambda keys: self._cache_observer.expand(keys or [], seam="worker")[0],
        }
        if self.capability is None or self.capability.meta:
            kw["registry_lookup"] = self.reachable_specs
        return kw

    def publish_dispatch_context(self) -> None:
        """Publish the child's own per-call ContextVars on the current context."""
        from scigent.delegation.spawn import set_parent_context
        from scigent.reasoning.delegation_sink import clear_delegation_sink
        from scigent.reasoning.skill_load_sink import clear_skill_load_sink

        set_parent_context(
            parent_session_id=self.session_id,
            parent_tools=list(self.tools),
            parent_declared_tool_scope=list(self.manifest.tool_scope) if self.manifest is not None else None,
            cancel_event=self.cancel_event,
        )
        clear_skill_load_sink()
        clear_delegation_sink()

    def tool_gate(self, *, brief_text: str, brief_row_id: int | None) -> Any:
        """The child's own headless ``ToolGate``, with the brief as its user request."""
        from scigent.kernel.agent import CONSEQUENTIAL, _expensive_lookup, safe_evaluate_rabbit_hole_budget
        from scigent.kernel.gates import ToolGate, review_plan_with_llm
        from scigent.kernel.skill_gate import SkillGate

        def reviewer(plan: str, tool_name: str) -> Any:
            return review_plan_with_llm(plan, router=self.router, user_request="", tool_name=tool_name)

        def budget(tool_name: str, args: dict[str, Any], in_turn_denials: int) -> tuple[str, str]:
            return safe_evaluate_rabbit_hole_budget(
                self.state_db,
                session_id=self.session_id,
                tool_name=tool_name,
                args=args,
                turn_id=0,
                in_turn_denials=in_turn_denials,
                config=self.config,
            )

        skill_embed = tuple(self.manifest.skill_embed) if self.manifest is not None else ()
        return ToolGate(
            consequential=CONSEQUENTIAL,
            reviewer=reviewer,
            reviewer_enabled=self.config.reviewer_enabled,
            expensive=_expensive_lookup(self.manifest, self.tools),
            user_request=brief_text,
            user_message_id=brief_row_id,
            max_revise_rounds=self.config.max_revise_rounds,
            budget_policy=budget,
            audit=self._audit,
            unattended=True,
            skill_gate=SkillGate(
                index=self._skills_index,
                scope=self.skill_scope,
                loaded_skills=set(skill_embed),
                persona=self.agent_id,
            ),
        )

    def _audit(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        success: bool = True,
        error: str | None = None,
        result_summary: str | None = None,
        effective_ok: bool | None = None,
        **_: Any,
    ) -> None:
        try:
            self.state_db.log_tool_call(
                session_id=self.session_id,
                turn_id=0,
                user_id_int=self.user_id_int,
                tool_name=tool_name,
                args=args,
                result_summary=result_summary or "(worker tool call — gated)",
                success=success,
                latency_ms=0,
                error=error,
                effective_ok=effective_ok,
            )
        except Exception:  # noqa: BLE001
            logger.warning("child %s: audit of %r failed", self.session_id, tool_name, exc_info=True)

    def run_tool_on_behalf(self, name: str, args: dict[str, Any], gate: Any) -> str:
        """Resolve, gate and run one ``request_tool`` escalation for this child and return its served text."""
        from scigent.kernel.content_guard import DEFAULT_MAX_RESULT_SIZE_CHARS, envelope
        from scigent.tools.mcp_server import execute_and_stub

        args = dict(args or {})
        spec = next((s for s in self.reachable_specs(name) if s.name == name), None)
        if spec is None:
            raise LookupError(f"request_tool: no reachable tool named {name!r}")
        decision = gate.decide(name, args, on_behalf=True)
        if not decision.allow or decision.ask:
            raise PermissionError(f"request_tool: {name} denied: {decision.message}")
        func = getattr(spec, "func", None)
        if func is None:
            raise RuntimeError(f"request_tool: {name} has no executable implementation")
        cap = getattr(spec, "max_result_size_chars", None)
        volatile = bool(getattr(spec, "volatile", False))
        _text, served, _key, findings, truncated, _ok = execute_and_stub(
            func,
            args,
            name,
            None if volatile else self.tool_cache(),
            volatile,
            max_chars=cap if cap is not None else DEFAULT_MAX_RESULT_SIZE_CHARS,
            session_id=self.session_id,
            active_agent_id=self.agent_id,
        )
        return envelope(served, source=name, findings=findings, truncated=truncated)

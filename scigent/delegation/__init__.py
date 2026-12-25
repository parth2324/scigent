"""Delegation — spawn child ScigentAgent Minds for focused sub-experiments.

Implements ``level1_delegation.md`` MVP slice (Plan 02 Task 2.19). The
``delegate_task`` tool spawns a child agent with:

- parent_session_id linkage (visible in State DB lineage)
- restricted tool scope (subset of parent's tools)
- restricted system prompt (focused on the sub-task)
- shared findings store (child writes flow up via the findings table)
- bg_review disabled (parent owns finding extraction)

Parallel groups + heartbeat + recursion caps land later (Plan 02 Tasks 2.20).
For MVP, sub-tasks run sequentially under a recursion-cap of 3.
"""

from scigent.delegation.spawn import delegate_parallel, delegate_task

__all__ = ["delegate_parallel", "delegate_task"]

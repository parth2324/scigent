"""Gateway — multi-tenant orchestrator.

MVP: single-user; the gateway is a thin factory that instantiates ScigentAgent
with a default tool set. Multi-tenant agent cache + LRU + ephemeral prompt
assembly (Plan 04 Tasks 4.1-4.5) land later.
"""

from scigent.gateway.runner import ScigentGateway

__all__ = ["ScigentGateway"]

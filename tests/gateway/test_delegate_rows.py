"""A delegated child's row is never rebuilt as a gateway session."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from scigent.gateway.runner import DelegateLineageError, GatewayContext, ScigentGateway


def test_make_agent_refuses_a_delegate_row() -> None:
    gw = ScigentGateway.__new__(ScigentGateway)
    row = {"id": "child-1", "spawn_kind": "delegate", "active_agent_id": "analyst"}
    gw._state_db = SimpleNamespace(get_session=lambda sid: row)
    with pytest.raises(DelegateLineageError):
        gw._make_agent(GatewayContext(), session_id="child-1")

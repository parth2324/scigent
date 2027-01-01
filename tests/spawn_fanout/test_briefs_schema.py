"""The ``delegate_parallel`` briefs schema and the fan-out row helpers that need no supervisor."""

from __future__ import annotations


from scigent.delegation.child_contract import child_contract_schema


def test_briefs_schema_carries_context_and_placement() -> None:
    from scigent.tools import delegation as delegation_tools

    schema = delegation_tools.delegate_parallel_briefs_schema()
    props = schema["items"]["properties"]
    assert list(props) == ["task", "persona", "tool_allowlist", "active_dir", "contract", "context", "placement"]
    assert props["contract"] == child_contract_schema()
    assert props["context"]["enum"] == ["fresh", "inherit"]
    assert props["placement"]["enum"] == ["same_process", "new_process"]
    assert schema["items"]["required"] == ["task"]
    assert delegation_tools.delegate_parallel.input_schema["properties"]["briefs"] == schema


def test_delegate_task_schema_shares_the_brief_placement_properties() -> None:
    from scigent.tools import delegation as delegation_tools

    props = delegation_tools.delegate_task.input_schema["properties"]
    briefs = delegation_tools.delegate_parallel_briefs_schema()["items"]["properties"]
    assert props["context"] == briefs["context"]
    assert props["placement"] == briefs["placement"]


def test_stop_descendants_is_noop_without_supervisor() -> None:
    from scigent.delegation import fanout, spawn

    assert fanout.current_fanout_supervisor() is None
    assert spawn.stop_delegated_descendants("host") == []

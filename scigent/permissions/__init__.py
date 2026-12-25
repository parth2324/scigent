"""Permission broker (throttling plan layer D) and the exclusive access contract (owner decisions Q1/Q2).

* :mod:`~scigent.permissions.policy` - tool category x autonomy mode -> allow / ask / deny.
* :mod:`~scigent.permissions.state` - the persisted grant, contract and request store (outside
  ``SCIGENT_HOME``: every row is privilege-bearing).
* :mod:`~scigent.permissions.access` - exclusive access contracts: user-only folder grants, inherited by
  children (narrowing only), and the ``..`` reach bound.
* :mod:`~scigent.permissions.broker` - the resolution chain with the ancestor walk at any depth, the
  60-minute deadline, ``answer_child_permission``, the lock-release rule and the read model.
* :mod:`~scigent.permissions.pre_tool_use` - the universal PreToolUse hook that never allows.
* :mod:`~scigent.permissions.code_dev` - the code-dev ``x4_adapters`` binding.

The process broker is ``scigent.permissions.broker.broker()`` (the submodule keeps its name).

Provider-free and Qt-free: nothing here imports a model provider, the kernel or ``scigent.platforms``.
"""

from __future__ import annotations

from scigent.permissions.broker import (
    TIMEOUT_MESSAGE,
    TIMEOUT_S,
    BrokerPorts,
    PermissionBroker,
    PermissionOutcome,
)

__all__ = [
    "TIMEOUT_MESSAGE",
    "TIMEOUT_S",
    "BrokerPorts",
    "PermissionBroker",
    "PermissionOutcome",
]

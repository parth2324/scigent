"""Schedulers — autonomous campaign execution.

MVP slice (Plan 06 task 6.9 simplified): a sequential ``launch_campaign`` that
explores a hypothesis through N iterations, spawning a focused child Mind per
iteration with a varying brief. Each child inherits the parent's tool scope
(minus delegate_task / launch_campaign). Findings flow up via the parent's
findings store.

Full MCTS (UCB1 + virtual loss + parallel workers + checkpoint/resume) lands
when ``discovery/run.py`` is ported wholesale (Plan 06 tasks 6.5-6.8). For
now, sequential exploration covers the 'go autonomous on this for 10 iterations'
use case from inside a conversation.
"""

from scigent.schedulers.api import (
    Campaign,
    cancel_campaign,
    launch_campaign,
    list_campaigns,
    status_campaign,
)

__all__ = [
    "Campaign",
    "cancel_campaign",
    "launch_campaign",
    "list_campaigns",
    "status_campaign",
]

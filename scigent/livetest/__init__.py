"""SCIGENT live-test harness (LT1, SOFT-1761).

Runs suite cases in-process through ``ScigentGateway.run_turn`` and captures output + latency + tool-path +
summary into a markdown report a Claude Code session reads to judge accuracy.
The harness only *observes* — it never changes kernel/agent/tool behavior.
"""

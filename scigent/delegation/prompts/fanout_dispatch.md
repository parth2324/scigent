<!-- Follow-up and re-ask queries to the fan-out coordinator. Loaded ONLY by
     scigent/delegation/fanout_prompts.py; rows use the "row" section of fanout_coordinator.md. -->
<!-- section: dispatch -->
[scigent runtime] Slots are free for more delegated agents. Issue exactly {{count}} Agent tool calls now, all in a single message, one per row below, copying each row exactly. Follow the same rules as before.

{{rows}}
<!-- section: reask -->
[scigent runtime] These agents were not started yet. Issue exactly {{count}} Agent tool calls now, all in a single message, one per row below, copying each row exactly. Do not start any other agent and do not repeat an agent that already started.

{{rows}}
